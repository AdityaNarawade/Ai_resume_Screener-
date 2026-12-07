
import os
import re
import io
import csv
import secrets
import imaplib
import email
import threading
import time
import smtplib
from email.message import EmailMessage
from email.header import decode_header
from email.utils import parseaddr
from functools import wraps

import pymupdf
from flask import Flask, render_template, request, jsonify, send_file, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from db import get_connection
from werkzeug.utils import secure_filename
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env'))


app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)

app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY", "change-this-secret-in-env")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv("SESSION_COOKIE_SECURE", "0") == "1"
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 8

def ensure_users_table():
    connection = get_connection()
    if connection is None:
        return False
    cursor = connection.cursor()
    try:
        cursor.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INT AUTO_INCREMENT PRIMARY KEY,
            full_name VARCHAR(120) NOT NULL,
            email VARCHAR(255) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            role VARCHAR(20) NOT NULL DEFAULT 'recruiter',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB""")
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'recruiter'")
        except Exception as migration_error:
            # Duplicate-column error is expected after the first migration.
            if "1060" not in str(migration_error) and "Duplicate column" not in str(migration_error):
                raise
        connection.commit()
        return True
    except Exception as exc:
        print("Users table setup error:", exc)
        return False
    finally:
        cursor.close()
        connection.close()

def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]

app.jinja_env.globals["csrf_token"] = csrf_token

@app.before_request
def require_login_and_csrf():
    public_endpoints = {"login", "register", "careers", "apply_for_job", "static"}
    if request.endpoint in {"static", None}:
        return None
    if request.endpoint not in {"login", "register", "careers", "apply_for_job"} and not session.get("user_id"):
        if request.path.startswith("/screen") or request.path.startswith("/history"):
            return jsonify({"error": "Please log in to continue."}), 401
        return redirect(url_for("login"))
    if request.method == "POST":
        token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
        if not token or not secrets.compare_digest(token, session.get("csrf_token", "")):
            return jsonify({"error": "Security token invalid. Refresh and try again."}), 400
    return None

@app.route("/register", methods=["GET", "POST"])
def register():
    ensure_users_table()
    if request.method == "POST":
        name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        account_type = request.form.get("account_type", "recruiter").strip().lower()
        if account_type not in {"candidate", "recruiter"}:
            account_type = "recruiter"
        if not name or not email or not password:
            flash("Please fill in all fields.", "error")
        elif len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        else:
            connection = get_connection()
            if connection is None:
                flash("Could not connect to MySQL. Check your database settings.", "error")
            else:
                cursor = connection.cursor()
                try:
                    cursor.execute("INSERT INTO users (full_name, email, password_hash, role) VALUES (%s, %s, %s, %s)", (name, email, generate_password_hash(password), account_type))
                    connection.commit()
                    flash("Account created. Please sign in.", "success")
                    return redirect(url_for("login"))
                except Exception as exc:
                    connection.rollback()
                    if "Duplicate" in str(exc) or "1062" in str(exc):
                        flash("An account with this email already exists.", "error")
                    else:
                        print("Registration error:", exc)
                        flash("Registration failed. Please check MySQL and try again.", "error")
                finally:
                    cursor.close()
                    connection.close()
    return render_template("register.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    ensure_users_table()
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        connection = get_connection()
        if connection is None:
            flash("Could not connect to MySQL. Check your database settings.", "error")
        else:
            cursor = connection.cursor(dictionary=True)
            try:
                cursor.execute("SELECT user_id, full_name, email, password_hash, role FROM users WHERE email = %s", (email,))
                user = cursor.fetchone()
                if user and check_password_hash(user["password_hash"], password):
                    session.clear()
                    session["user_id"] = user["user_id"]
                    session["user_name"] = user["full_name"]
                    session["user_email"] = user["email"]
                    session["user_role"] = user.get("role", "recruiter")
                    session["csrf_token"] = secrets.token_urlsafe(32)
                    session.permanent = True
                    
                    if session["user_role"] in ("admin", "recruiter"):
                     return redirect(url_for("admin_dashboard"))

                    if session["user_role"] == "candidate":
                     return redirect(url_for("candidate_dashboard"))

                    flash("Your account role is not recognized.", "error")
                    session.clear()
                    return redirect(url_for("login"))

                    flash("Incorrect email or password.", "error")
            finally:
                cursor.close()
                connection.close()
    return render_template("login.html")

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))

# app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024
UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", os.path.join(BASE_DIR, "resumes"))

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
# Supported skills
SKILLS = [
    "Python", "SQL", "Excel", "Power BI", "Tableau",
    "Machine Learning", "Statistics", "Pandas", "NumPy",
    "Matplotlib", "Seaborn", "Data Analysis",
    "Data Visualization", "MySQL", "PostgreSQL",
    "Java", "C++", "HTML", "CSS", "JavaScript",
    "Deep Learning", "NLP", "Communication",
    "Problem Solving", "Flask", "Django",
    "ETL", "Data Cleaning", "Microsoft Excel",
    "Business Analysis"
]

screening_results_by_user = {}


# Extract text from PDF
def extract_pdf_text(file):
    pdf_data = file.read()

    with pymupdf.open(
        stream=pdf_data,
        filetype="pdf"
    ) as document:

        text = ""

        for page in document:
            text += page.get_text()

    return text


# Extract email
def extract_email(text):
    match = re.search(
        r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b',
        text
    )

    return match.group(0) if match else "Not found"


# Extract skills
def extract_skills(text):
    found = []

    for skill in SKILLS:

        pattern = r'(?<!\w)' + re.escape(skill) + r'(?!\w)'

        if re.search(pattern, text, re.IGNORECASE):
            found.append(skill)

    return found


# Calculate NLP similarity
def similarity_score(resume_text, job_text):

    try:
        vectorizer = TfidfVectorizer(
            stop_words="english",
            ngram_range=(1, 2)
        )

        matrix = vectorizer.fit_transform([
            resume_text,
            job_text
        ])

        score = cosine_similarity(
            matrix[0:1],
            matrix[1:2]
        )[0][0]

        return round(score * 100, 1)

    except ValueError:
        return 0.0


# Home page
@app.route("/")

@app.route("/")
def home():

    if not session.get("user_id"):
        return redirect(url_for("login"))

    role = session.get("user_role")

    if role in ("admin", "recruiter"):
        return redirect(url_for("admin_dashboard"))

    if role == "candidate":
        return redirect(url_for("candidate_dashboard"))

    session.clear()
    return redirect(url_for("login"))


def save_screening_to_database(
    job_description,
    results,
    uploaded_data
):

    connection = get_connection()

    if connection is None:
        raise Exception("Unable to connect to MySQL database.")

    cursor = connection.cursor()

    try:

        # Save job description
        cursor.execute("""
            INSERT INTO jobs (job_description)
            VALUES (%s)
        """, (job_description,))

        job_id = cursor.lastrowid

        # Save each candidate
        for candidate in results:

            original_file = candidate["name"]

            # Find the corresponding uploaded file data
            resume_data = uploaded_data[original_file]

            email = candidate["email"]

            # Candidate name from filename
            candidate_name = os.path.splitext(
                original_file
            )[0]

            cursor.execute("""
                INSERT INTO candidates
                (candidate_name, email)
                VALUES (%s, %s)
            """, (
                candidate_name,
                email if email != "Not found" else None
            ))

            candidate_id = cursor.lastrowid

            # Save resume file
            safe_filename = secure_filename(original_file)

            unique_filename = (
                f"{job_id}_{candidate_id}_{safe_filename}"
            )

            file_path = os.path.join(
                app.config["UPLOAD_FOLDER"],
                unique_filename
            )

            with open(file_path, "wb") as resume_file:

                resume_file.write(resume_data["file_bytes"])

            # Save resume information
            cursor.execute("""
                INSERT INTO resumes
                (
                    candidate_id,
                    job_id,
                    file_name,
                    file_path,
                    extracted_text
                )
                VALUES (%s, %s, %s, %s, %s)
            """, (
                candidate_id,
                job_id,
                original_file,
                file_path,
                resume_data["text"]
            ))

            resume_id = cursor.lastrowid

            # Save scores
            cursor.execute("""
                INSERT INTO screening_results
                (
                    candidate_id,
                    job_id,
                    resume_id,
                    skill_score,
                    text_score,
                    final_score,
                    candidate_rank
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                candidate_id,
                job_id,
                resume_id,
                candidate["skill_score"],
                candidate["text_score"],
                candidate["final_score"],
                candidate["rank"]
            ))

            # Save candidate skills
            for skill in candidate["skills"]:

                cursor.execute("""
                    INSERT INTO candidate_skills
                    (
                        candidate_id,
                        resume_id,
                        skill_name,
                        is_matched
                    )
                    VALUES (%s, %s, %s, %s)
                """, (
                    candidate_id,
                    resume_id,
                    skill,
                    skill in candidate["matched"]
                ))

        connection.commit()

        return job_id

    except Exception as error:

        connection.rollback()

        raise error

    finally:

        cursor.close()

        connection.close()

# Resume screening

@app.route("/screen", methods=["POST"])
def screen():
    global screening_results_by_user
    # Initialize results for this screening request
    screening_results = []
    

    job_description = request.form.get(
        "job_description", ""
    ).strip()

    uploaded_files = request.files.getlist("resumes")

    if not job_description:
        return jsonify({
            "error": "Please enter a job description."
        }), 400

    if not any(f.filename for f in uploaded_files):
        return jsonify({
            "error": "Please upload PDF resumes."
        }), 400

    job_skills = extract_skills(job_description)

    if not job_skills:
        return jsonify({
            "error": "No supported skills found in job description."
        }), 400

    screening_results_by_user.setdefault(session.get("user_id"), [])

    uploaded_data = {}

    for file in uploaded_files:

        if not file.filename:
            continue

        if not file.filename.lower().endswith(".pdf"):
            continue

        try:

            # Read file bytes once
            file_bytes = file.read()

            # Extract PDF text
            resume_text = extract_pdf_text(
                io.BytesIO(file_bytes)
            )

            if not resume_text.strip():
                continue

            candidate_skills = extract_skills(
                resume_text
            )

            matched_skills = [
                skill for skill in job_skills
                if skill in candidate_skills
            ]

            missing_skills = [
                skill for skill in job_skills
                if skill not in candidate_skills
            ]

            skill_score = (
                len(matched_skills) / len(job_skills)
            ) * 100

            text_score = similarity_score(
                resume_text,
                job_description
            )

            final_score = (
                0.60 * skill_score +
                0.40 * text_score
            )

            filename = file.filename

            screening_results.append({

                "name": filename,

                "email": extract_email(resume_text),

                "skills": candidate_skills,

                "matched": matched_skills,

                "missing": missing_skills,

                "skill_score": round(skill_score, 1),

                "text_score": round(text_score, 1),

                "final_score": round(final_score, 1)

            })

            uploaded_data[filename] = {

                "file_bytes": file_bytes,

                "text": resume_text

            }

        except Exception as error:

            print("PDF processing error:", error)

            continue

    if not screening_results:

        return jsonify({
            "error": "No readable PDF resumes found."
        }), 400

    # Rank candidates
    screening_results.sort(
        key=lambda x: x["final_score"],
        reverse=True
    )

    for rank, candidate in enumerate(
        screening_results, 1
    ):

        candidate["rank"] = rank

    screening_results_by_user[session.get("user_id")] = screening_results

    # Save results in MySQL
    try:

        job_id = save_screening_to_database(
            job_description,
            screening_results,
            uploaded_data
        )

    except Exception as error:

        print("Database saving error:", error)

        return jsonify({
            "error": "Screening completed, but database saving failed. Check MySQL connection and database tables.",
            "details": str(error)
        }), 500

    return jsonify({

        "results": screening_results,

        "total": len(screening_results),

        "job_skills": job_skills,

        "job_id": job_id,

        "message": "Screening results saved successfully."

    })


# Download CSV
@app.route("/download")
def download():

    output = io.StringIO()

    writer = csv.writer(output)

    writer.writerow([
        "Rank",
        "Resume",
        "Email",
        "Matched Skills",
        "Missing Skills",
        "Skill Score",
        "Text Similarity",
        "Final Score"
    ])

    for candidate in screening_results_by_user.get(session.get("user_id"), []):

        writer.writerow([
            candidate["rank"],
            candidate["name"],
            candidate["email"],
            ", ".join(candidate["matched"]),
            ", ".join(candidate["missing"]),
            candidate["skill_score"],
            candidate["text_score"],
            candidate["final_score"]
        ])

    memory = io.BytesIO(
        output.getvalue().encode("utf-8-sig")
    )

    memory.seek(0)

    return send_file(
        memory,
        mimetype="text/csv",
        as_attachment=True,
        download_name="candidate_screening_results.csv"
    )





# File size error
@app.errorhandler(413)
def file_too_large(error):

    return jsonify({
        "error": "Total upload size must be below 30 MB."
    }), 413

@app.route("/history")
def screening_history():

    connection = get_connection()

    if connection is None:

        return jsonify({
            "error": "Database connection failed."
        }), 500

    cursor = connection.cursor(dictionary=True)

    try:

        cursor.execute("""
            SELECT
                sr.result_id,
                j.job_id,
                j.job_title,
                c.candidate_name,
                c.email,
                r.file_name,
                sr.skill_score,
                sr.text_score,
                sr.final_score,
                sr.candidate_rank,
                sr.screened_at

            FROM screening_results sr

            JOIN candidates c
                ON sr.candidate_id = c.candidate_id

            JOIN jobs j
                ON sr.job_id = j.job_id

            JOIN resumes r
                ON sr.resume_id = r.resume_id

            ORDER BY sr.screened_at DESC
        """)

        results = cursor.fetchall()

        for row in results:

            row["screened_at"] = str(
                row["screened_at"]
            )

        return jsonify(results)

    except Exception as error:

        return jsonify({
            "error": str(error)
        }), 500

    finally:

        cursor.close()

        connection.close()


# -----------------------------------------------------------------------------
# PUBLIC APPLICATION PORTAL + ADMIN RECRUITMENT WORKSPACE + EMAIL INTAKE
# -----------------------------------------------------------------------------
from functools import wraps as _wraps

app.config.setdefault("MAX_CONTENT_LENGTH", 20 * 1024 * 1024)  # 20 MB per request



def admin_required(view):
    @_wraps(view)
    def wrapped(*args, **kwargs):

        if not session.get("user_id"):
            return redirect(url_for("login"))

        user_role = session.get("user_role")

        if user_role not in ("admin", "recruiter"):
            return "Recruiter or admin access required.", 403

        return view(*args, **kwargs)

    return wrapped



def candidate_required(view):
    @_wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        if session.get("user_role") != "candidate":
            return redirect(url_for("home"))
        return view(*args, **kwargs)
    return wrapped


def ensure_workflow_tables():
    connection = get_connection()
    if connection is None:
        raise RuntimeError("Cannot connect to MySQL")
    cursor = connection.cursor()
    try:
        cursor.execute("""CREATE TABLE IF NOT EXISTS job_postings (
            job_id INT AUTO_INCREMENT PRIMARY KEY,
            title VARCHAR(180) NOT NULL,
            description TEXT NOT NULL,
            required_skills TEXT NOT NULL,
            min_score DECIMAL(5,2) NOT NULL DEFAULT 60,
            status ENUM('open','closed') NOT NULL DEFAULT 'open',
            created_by INT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_job_status(status)
        ) ENGINE=InnoDB""")
        cursor.execute("""CREATE TABLE IF NOT EXISTS applications (
            application_id BIGINT AUTO_INCREMENT PRIMARY KEY,
            job_id INT NOT NULL,
            full_name VARCHAR(160) NOT NULL,
            email VARCHAR(255) NOT NULL,
            phone VARCHAR(40) NULL,
            self_declared_skills TEXT NULL,
            experience_years DECIMAL(4,1) NULL,
            screening_reasons TEXT NULL,
            screening_suggestions TEXT NULL,
            missing_skills TEXT NULL,
            resume_filename VARCHAR(255) NOT NULL,
            resume_path VARCHAR(600) NOT NULL,
            extracted_text LONGTEXT NOT NULL,
            skill_score DECIMAL(5,2) NOT NULL,
            text_score DECIMAL(5,2) NOT NULL,
            final_score DECIMAL(5,2) NOT NULL,
            recommendation ENUM('Shortlisted','Not Shortlisted') NOT NULL,
            status ENUM('New','Reviewed','Interview','Hired','Rejected') NOT NULL DEFAULT 'New',
            source ENUM('website','email') NOT NULL,
            external_message_id VARCHAR(255) NULL UNIQUE,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT fk_app_job FOREIGN KEY(job_id) REFERENCES job_postings(job_id),
            INDEX idx_app_job(job_id), INDEX idx_app_score(final_score)
        ) ENGINE=InnoDB""")
        # Safe additive migrations for existing TalentRank databases.
        for column_name, column_sql in (
            ("self_declared_skills", "ALTER TABLE applications ADD COLUMN self_declared_skills TEXT NULL"),
            ("experience_years", "ALTER TABLE applications ADD COLUMN experience_years DECIMAL(4,1) NULL"),
            ("screening_reasons", "ALTER TABLE applications ADD COLUMN screening_reasons TEXT NULL"),
            ("screening_suggestions", "ALTER TABLE applications ADD COLUMN screening_suggestions TEXT NULL"),
            ("missing_skills", "ALTER TABLE applications ADD COLUMN missing_skills TEXT NULL"),
        ):
            try:
                cursor.execute(column_sql)
            except Exception as migration_error:
                if "1060" not in str(migration_error) and "Duplicate column" not in str(migration_error):
                    raise
        cursor.execute("""CREATE TABLE IF NOT EXISTS application_skills (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            application_id BIGINT NOT NULL,
            skill_name VARCHAR(100) NOT NULL,
            is_matched BOOLEAN NOT NULL DEFAULT 0,
            FOREIGN KEY(application_id) REFERENCES applications(application_id) ON DELETE CASCADE
        ) ENGINE=InnoDB""")
        connection.commit()
    finally:
        cursor.close()
        connection.close()



# Skill aliases help recognize equivalent wording, but only when the resume or
# candidate's own declaration contains the evidence.
SKILL_ALIASES = {
    "python": ["python", "pandas", "numpy", "scikit-learn", "sklearn", "pytorch", "flask"],
    "sql": ["sql", "mysql", "postgresql", "postgres", "sqlite", "sql server", "queries", "joins"],
    "excel": ["excel", "microsoft excel", "pivot table", "vlookup", "xlookup", "power query"],
    "power bi": ["power bi", "dax", "power query", "powerbi"],
    "tableau": ["tableau", "calculated fields", "tableau dashboard"],
    "machine learning": ["machine learning", "ml", "classification", "regression", "clustering", "model training"],
    "statistics": ["statistics", "statistical analysis", "hypothesis testing", "p-value", "standard deviation"],
    "data visualization": ["data visualization", "visualization", "dashboard", "charts", "matplotlib", "seaborn", "plotly"],
    "data analysis": ["data analysis", "exploratory data analysis", "eda", "data cleaning", "data preprocessing"],
    "communication": ["communication", "presented findings", "stakeholder", "client presentation"],
    "project management": ["project management", "managed project", "project planning", "agile", "scrum"],
}

def _normalize_skill(value):
    return re.sub(r"\s+", " ", (value or "").strip().lower())

def _skill_is_evidenced(skill, text):
    normalized = _normalize_skill(skill)
    text_l = (text or "").lower()
    aliases = SKILL_ALIASES.get(normalized, [normalized])
    return any(re.search(r"(?<![a-z0-9])" + re.escape(alias.lower()) + r"(?![a-z0-9])", text_l)
               for alias in aliases if alias)

def build_candidate_feedback(required_skills, matched_skills, final_score, threshold):
    required = [x.strip() for x in (required_skills or "").split(",") if x.strip()]
    matched_norm = {_normalize_skill(x) for x in matched_skills}
    missing = [x for x in required if _normalize_skill(x) not in matched_norm]
    reasons = []
    if missing:
        reasons.append("The submitted information did not clearly demonstrate: " + ", ".join(missing[:8]) + ".")
    if final_score < threshold:
        reasons.append(f"The current match score ({final_score:.1f}%) is below this role's review threshold ({threshold:.1f}%).")
    if not reasons:
        reasons.append("The application did not meet the configured screening threshold.")
    suggestions = []
    if missing:
        suggestions.append("If you have experience with " + ", ".join(missing[:8]) +
                           ", add specific project or work examples showing how you used those skills.")
    suggestions.append("Add measurable outcomes, tools used, responsibilities and the duration of relevant experience.")
    suggestions.append("Tailor the resume summary and project descriptions to the responsibilities in the job posting.")
    return reasons, suggestions, missing

def score_resume_for_job(resume_text, job_description, required_skills, self_declared_skills=""):
    skills = [x.strip() for x in required_skills.split(",") if x.strip()]
    if not skills:
        skills = extract_skills(job_description)
    candidate_skills = extract_skills(resume_text)
    declared = [x.strip() for x in re.split(r"[,;\n]", self_declared_skills or "") if x.strip()]
    evidence_text = (resume_text or "") + "\n" + ", ".join(declared)
    matched = [skill for skill in skills if _skill_is_evidenced(skill, evidence_text)]
    skill_score = (len(matched) / len(skills) * 100) if skills else 0.0
    text_score = similarity_score(resume_text, job_description)
    # Resume text similarity is supporting evidence, not a replacement for skill evidence.
    final_score = round(0.60 * skill_score + 0.40 * text_score, 1)
    all_candidate_skills = list(dict.fromkeys(candidate_skills + declared))
    return all_candidate_skills, matched, round(skill_score, 1), text_score, final_score


import ssl

def send_candidate_result_email(
    to_email,
    candidate_name,
    job_title,
    recommendation,
    final_score,
    threshold,
    reasons=None,
    suggestions=None
):
    """Send candidate screening result using Gmail SMTP."""

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = "".join(os.getenv("SMTP_PASSWORD", "").split())
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))

    if not smtp_user or not smtp_password:
        app.logger.error(
            "EMAIL FAILED: SMTP_USER or SMTP_PASSWORD is missing."
        )
        return False

    if not to_email or "@" not in to_email:
        app.logger.error("EMAIL FAILED: Invalid candidate email.")
        return False

    if recommendation == "Not Shortlisted":

        reason_text = "\n".join(
            "- " + str(reason) for reason in (reasons or [])
        )

        suggestion_text = "\n".join(
            "- " + str(item) for item in (suggestions or [])
        )

        body = f"""
Hello {candidate_name},

Thank you for applying for {job_title}.

After an initial AI-assisted review, your application has not
been shortlisted for the next stage.

Your match score: {final_score:.1f}%
Required score: {threshold:.1f}%

REASONS:
{reason_text}

SUGGESTIONS:
{suggestion_text}

This assessment is based on the information in your submitted
application and does not determine your actual abilities.

If you have relevant experience or skills that were not clearly
mentioned in your resume, please consider adding them in future
applications.

Regards,
TalentRank Recruitment Team
"""
    else:

        body = f"""
Hello {candidate_name},

Thank you for applying for {job_title}.

Your application has met the initial AI screening threshold.

Match score: {final_score:.1f}%
Required score: {threshold:.1f}%

Our recruitment team will review your application and contact
you regarding the next steps.

Regards,
TalentRank Recruitment Team
"""

    msg = EmailMessage()
    msg["Subject"] = (
        f"Application Update - {job_title} | TalentRank"
    )
    msg["From"] = smtp_user
    msg["To"] = to_email
    msg.set_content(body)

    try:
        context = ssl.create_default_context()

        if smtp_port == 465:
            with smtplib.SMTP_SSL(
                smtp_host,
                smtp_port,
                context=context,
                timeout=30
            ) as server:
                server.login(smtp_user, smtp_password)
                server.send_message(msg)

        else:
            with smtplib.SMTP(
                smtp_host,
                smtp_port,
                timeout=30
            ) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(smtp_user, smtp_password)
                server.send_message(msg)

        app.logger.info(
            "EMAIL SENT successfully to %s for application result.",
            to_email
        )
        return True

    except Exception:
        app.logger.exception(
            "GMAIL SMTP ERROR: Could not send email to %s",
            to_email
        )
        return False

@app.route("/admin/test-email", methods=["POST"])
@admin_required
def test_email():

    recipient = session.get("user_email")

    try:
        sent = send_candidate_result_email(
            recipient,
            "TalentRank Admin",
            "Gmail Configuration Test",
            "Not Shortlisted",
            45,
            60,
            ["Test rejection reason"],
            ["Test improvement suggestion"]
        )

        if sent:
            return jsonify({
                "ok": True,
                "message": f"Test email sent to {recipient}"
            })

        return jsonify({
            "ok": False,
            "message": "Email not sent. Check Flask terminal logs."
        }), 500

    except Exception:
        app.logger.exception("Test email failed")
        return jsonify({"ok": False}), 500



    # ==========================================
    # AUTOMATIC CANDIDATE EMAIL NOTIFICATION
    # ==========================================

    email_sent = False
    email_error = None

    try:
        if not applicant_email or "@" not in applicant_email:
            raise ValueError("Candidate email address is invalid.")

        email_sent = send_candidate_result_email(
            to_email=applicant_email.strip().lower(),
            candidate_name=full_name,
            job_title=job["title"],
            recommendation=recommendation,
            final_score=float(final_score),
            threshold=float(threshold),
            reasons=reasons,
            suggestions=suggestions
        )

        if email_sent:
            app.logger.info(
                "Candidate notification sent successfully. Application ID: %s",
                application_id
            )
        else:
            email_error = "Email function returned False."

    except Exception as e:
        email_error = str(e)

        app.logger.exception(
            "Candidate email failed. Application ID: %s",
            application_id
        )

    # ==========================================
    # RETURN SCREENING RESULT
    # ==========================================

    return {
        "application_id": application_id,
        "final_score": final_score,
        "recommendation": recommendation,
        "skill_score": skill_score,
        "text_score": text_score,
        "matched_skills": matched,
        "missing_skills": missing_skills,
        "reasons": reasons,
        "suggestions": suggestions,
        "email_sent": email_sent,
        "email_error": email_error
    }


def get_open_jobs():
    ensure_workflow_tables()
    connection = get_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute("SELECT job_id,title,description,required_skills,min_score,created_at FROM job_postings WHERE status='open' ORDER BY created_at DESC")
        return cursor.fetchall()
    finally:
        cursor.close(); connection.close()


@app.route("/careers")
def careers():
    try:
        jobs = get_open_jobs()
    except Exception as exc:
        return f"Job portal is temporarily unavailable: {exc}", 503
    return render_template("careers.html", jobs=jobs)


@app.route("/apply/<int:job_id>", methods=["GET", "POST"])
def apply_for_job(job_id):
    try:
        ensure_workflow_tables()
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT * FROM job_postings WHERE job_id=%s AND status='open'", (job_id,))
        job = cursor.fetchone()
        cursor.close(); connection.close()
        if not job:
            return "This job is no longer accepting applications.", 404
        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            applicant_email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            resume = request.files.get("resume")
            if not full_name or not applicant_email or not resume or not resume.filename:
                flash("Please complete your details and attach a PDF resume.", "error")
                return render_template("apply.html", job=job)
            if not resume.filename.lower().endswith(".pdf"):
                flash("Only PDF resumes are accepted.", "error")
                return render_template("apply.html", job=job)
            file_bytes = resume.read()
            if len(file_bytes) > 10 * 1024 * 1024:
                flash("Resume must be 10 MB or smaller.", "error")
                return render_template("apply.html", job=job)
            try:
                resume_text = extract_pdf_text(io.BytesIO(file_bytes))
                if not resume_text.strip():
                    raise ValueError("No readable text found in the PDF. Please upload a text-based PDF.")
                self_declared_skills = request.form.get("additional_skills", "").strip()
                try:
                    experience_years = float(request.form.get("experience_years", "0") or 0)
                    if experience_years < 0 or experience_years > 60:
                        raise ValueError()
                except ValueError:
                    flash("Enter experience between 0 and 60 years.", "error")
                    return render_template("apply.html", job=job)
                result = save_application(
                    job, full_name, applicant_email, phone, resume.filename, file_bytes,
                    resume_text, "website", self_declared_skills=self_declared_skills,
                    experience_years=experience_years)
                
                return render_template("apply_success.html", job=job, result=result)
            except Exception as exc:
                flash(f"Application could not be processed: {exc}", "error")
        return render_template("apply.html", job=job)
    except Exception as exc:
        return f"Application portal error: {exc}", 500


@app.route("/candidate")
@candidate_required
def candidate_dashboard():
    ensure_workflow_tables()
    connection = get_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute("""SELECT a.application_id, a.full_name, a.email, a.final_score,
            a.recommendation, a.status, a.applied_at, j.title AS job_title
            FROM applications a JOIN job_postings j ON j.job_id=a.job_id
            WHERE LOWER(a.email)=LOWER(%s) ORDER BY a.applied_at DESC""",
            (session.get("user_email", ""),))
        applications = cursor.fetchall()
        jobs = get_open_jobs()
        return render_template("candidate.html", applications=applications, jobs=jobs)
    finally:
        cursor.close()
        connection.close()


@app.route("/admin")
@admin_required
def admin_dashboard():
    ensure_workflow_tables()
    connection = get_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute("SELECT j.*, COUNT(a.application_id) AS applicant_count FROM job_postings j LEFT JOIN applications a ON a.job_id=j.job_id GROUP BY j.job_id ORDER BY j.created_at DESC")
        jobs = cursor.fetchall()
        cursor.execute("""SELECT a.*,j.title AS job_title FROM applications a
            JOIN job_postings j ON j.job_id=a.job_id ORDER BY a.applied_at DESC LIMIT 500""")
        applicants = cursor.fetchall()
        cursor.execute("SELECT COUNT(*) AS total, COALESCE(SUM(recommendation='Shortlisted'),0) AS shortlisted FROM applications")
        stats = cursor.fetchone()
        cursor.execute("""SELECT j.job_id, j.title,
            COUNT(a.application_id) AS applicant_count,
            COALESCE(SUM(a.recommendation='Shortlisted'),0) AS shortlisted_count,
            COALESCE(ROUND(AVG(a.final_score),1),0) AS average_score
            FROM job_postings j LEFT JOIN applications a ON a.job_id=j.job_id
            GROUP BY j.job_id,j.title ORDER BY j.created_at DESC""")
        analytics_jobs = cursor.fetchall()
        cursor.execute("SELECT recommendation, COUNT(*) AS total FROM applications GROUP BY recommendation")
        recommendation_rows = cursor.fetchall()
        recommendation_counts = {row['recommendation']: int(row['total'] or 0) for row in recommendation_rows}
        cursor.execute("SELECT status, COUNT(*) AS total FROM applications GROUP BY status")
        status_rows = cursor.fetchall()
        status_counts = {row['status']: int(row['total'] or 0) for row in status_rows}
        chart_jobs = [{
            'title': row['title'], 'applicants': int(row['applicant_count'] or 0),
            'shortlisted': int(row['shortlisted_count'] or 0),
            'average_score': float(row['average_score'] or 0)
        } for row in analytics_jobs]
        return render_template("admin.html", jobs=jobs, applicants=applicants, stats=stats,
            chart_jobs=chart_jobs, recommendation_counts=recommendation_counts, status_counts=status_counts)
    finally:
        cursor.close(); connection.close()


@app.route("/admin/jobs", methods=["POST"])
@admin_required
def create_job():
    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    skills = request.form.get("required_skills", "").strip()
    try:
        min_score = float(request.form.get("min_score", "60"))
        if not 0 <= min_score <= 100: raise ValueError()
    except ValueError:
        flash("Minimum score must be between 0 and 100.", "error")
        return redirect(url_for("admin_dashboard"))
    if not title or not description or not skills:
        flash("Enter a job title, description, and required skills.", "error")
        return redirect(url_for("admin_dashboard"))
    ensure_workflow_tables()
    connection = get_connection(); cursor = connection.cursor()
    try:
        cursor.execute("INSERT INTO job_postings(title,description,required_skills,min_score,created_by) VALUES(%s,%s,%s,%s,%s)",
                       (title, description, skills, min_score, session["user_id"]))
        connection.commit(); flash("Job published. Candidates can now apply from the public careers page.", "success")
    except Exception as exc:
        connection.rollback(); flash(f"Could not create job: {exc}", "error")
    finally:
        cursor.close(); connection.close()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/applications/<int:application_id>/status", methods=["POST"])
@admin_required
def update_application_status(application_id):
    status = request.form.get("status", "")
    allowed = {"New", "Reviewed", "Interview", "Hired", "Rejected"}
    if status not in allowed:
        return jsonify({"error": "Invalid status"}), 400
    connection = get_connection(); cursor = connection.cursor()
    try:
        cursor.execute("UPDATE applications SET status=%s WHERE application_id=%s", (status, application_id))
        connection.commit()
        if cursor.rowcount == 0: return jsonify({"error": "Application not found"}), 404
        return jsonify({"ok": True, "status": status})
    finally:
        cursor.close(); connection.close()


def _decode_header_value(value):
    parts = decode_header(value or "")
    return "".join((part.decode(enc or "utf-8", errors="replace") if isinstance(part, bytes) else part) for part, enc in parts)


def sync_recruitment_mailbox():
    host = os.getenv("IMAP_HOST", "").strip()
    username = os.getenv("IMAP_USER", "").strip()
    password = os.getenv("IMAP_PASSWORD", "")
    if not host or not username or not password:
        return {"ok": False, "message": "Email intake is not configured. Add IMAP_HOST, IMAP_USER, and IMAP_PASSWORD to the environment."}
    ensure_workflow_tables()
    mailbox = imaplib.IMAP4_SSL(host, int(os.getenv("IMAP_PORT", "993")))
    imported = 0; skipped = 0
    try:
        mailbox.login(username, password)
        mailbox.select(os.getenv("IMAP_FOLDER", "INBOX"))
        status, data = mailbox.uid("search", None, "UNSEEN")
        if status != "OK": return {"ok": False, "message": "Could not search the recruitment inbox."}
        uids = data[0].split() if data and data[0] else []
        for uid in uids[:100]:
            status, message_data = mailbox.uid("fetch", uid, "(RFC822)")
            if status != "OK" or not message_data or not isinstance(message_data[0], tuple):
                continue
            msg = email.message_from_bytes(message_data[0][1])
            subject = _decode_header_value(msg.get("Subject", ""))
            sender_name, sender_email = parseaddr(msg.get("From", ""))
            job_id_match = re.search(r"\[JOB\s*:\s*(\d+)\]", subject, re.I)
            connection = get_connection(); cursor = connection.cursor(dictionary=True)
            try:
                if job_id_match:
                    cursor.execute("SELECT * FROM job_postings WHERE job_id=%s AND status='open'", (int(job_id_match.group(1)),))
                else:
                    cursor.execute("SELECT * FROM job_postings WHERE status='open' ORDER BY created_at DESC LIMIT 2")
                possible_jobs = cursor.fetchall()
            finally:
                cursor.close(); connection.close()
            if len(possible_jobs) != 1:
                skipped += 1
                continue
            job = possible_jobs[0]
            pdf_parts = []
            for part in msg.walk():
                filename = part.get_filename()
                if filename and filename.lower().endswith(".pdf"):
                    pdf_parts.append(( _decode_header_value(filename), part.get_payload(decode=True) or b""))
            if not pdf_parts:
                skipped += 1
                continue
            for filename, file_bytes in pdf_parts:
                try:
                    if len(file_bytes) > 10 * 1024 * 1024:
                        skipped += 1; continue
                    resume_text = extract_pdf_text(io.BytesIO(file_bytes))
                    if not resume_text.strip():
                        skipped += 1; continue
                    applicant_email = extract_email(resume_text)
                    if applicant_email == "Not found": applicant_email = sender_email
                    full_name = sender_name or os.path.splitext(filename)[0]
                    save_application(job, full_name, applicant_email, "", filename,
                                     file_bytes, resume_text, "email", "imap:" + uid.decode() + ":" + secure_filename(filename))
                    imported += 1
                except Exception as exc:
                    print("Email resume import failed:", exc); skipped += 1
            mailbox.uid("store", uid, "+FLAGS", "\\Seen")
        return {"ok": True, "imported": imported, "skipped": skipped,
                "message": f"Email sync finished: {imported} resume(s) imported; {skipped} skipped."}
    finally:
        try: mailbox.logout()
        except Exception: pass


@app.route("/admin/email-sync", methods=["POST"])
@admin_required
def admin_email_sync():
    try:
        result = sync_recruitment_mailbox()
        return jsonify(result), (200 if result.get("ok") else 400)
    except Exception as exc:
        print("Mailbox sync error:", exc)
        return jsonify({"ok": False, "message": "Email sync failed. Check IMAP settings and server logs."}), 500


@app.route("/admin/applications/<int:application_id>/resume")
@admin_required
def admin_view_resume(application_id):
    connection = get_connection(); cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute("SELECT resume_path,resume_filename FROM applications WHERE application_id=%s", (application_id,))
        row = cursor.fetchone()
        if not row or not os.path.isfile(row["resume_path"]):
            return "Resume file not found. If this app was redeployed without persistent storage, the original file may no longer exist.", 404
        return send_file(row["resume_path"], as_attachment=True, download_name=row["resume_filename"], mimetype="application/pdf")
    finally:
        cursor.close(); connection.close()


def start_background_email_worker():
    """Poll configured recruitment inbox without requiring the admin page to stay open."""
    if os.getenv("ENABLE_EMAIL_BACKGROUND_SYNC", "0") != "1":
        return
    if not (os.getenv("IMAP_HOST") and os.getenv("IMAP_USER") and os.getenv("IMAP_PASSWORD")):
        print("Email background worker not started: IMAP settings are incomplete.")
        return

    def run_worker():
        while True:
            try:
                result = sync_recruitment_mailbox()
                if result.get("imported") or not result.get("ok"):
                    print("TalentRank email sync:", result.get("message"))
            except Exception as exc:
                print("TalentRank background email sync error:", exc)
            time.sleep(max(30, int(os.getenv("EMAIL_SYNC_INTERVAL_SECONDS", "60"))))

    thread = threading.Thread(target=run_worker, name="talentrank-email-sync", daemon=True)
    thread.start()
    print("TalentRank email background worker started.")


if os.getenv("ENABLE_EMAIL_BACKGROUND_SYNC", "0") == "1":
    start_background_email_worker()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
