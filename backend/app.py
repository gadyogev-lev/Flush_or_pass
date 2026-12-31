import io
import os
import uuid
from pathlib import Path
from dotenv import load_dotenv
from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for
from PIL import Image
from supabase import Client, create_client

try:
    from filters import fetch_filtered_restrooms, parse_filter_params
except ImportError:
    from backend.filters import fetch_filtered_restrooms, parse_filter_params

# טעינת .env שנמצא בתיקיית השורש (רמה אחת מעל backend/)
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = (
    Path("/templates")
    if Path("/templates").exists()
    else (BASE_DIR / "templates" if (BASE_DIR / "templates").exists() else BASE_DIR.parent / "templates")
)
app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev_secret_key_flush_or_pass")

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_ANON_KEY")

supabase: Client | None = None
if SUPABASE_URL and SUPABASE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

BUCKET_NAME = "review-images"


def compress_and_upload_image(file_storage, restroom_id: int) -> str | None:
    """דוחס את התמונה ל-JPEG קל ומעלה ל-Supabase Storage."""
    if not file_storage or not file_storage.filename or not supabase:
        return None

    img = Image.open(file_storage.stream).convert("RGB")
    img.thumbnail((1280, 1280))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75, optimize=True)
    buf.seek(0)

    file_path = f"restroom_{restroom_id}/{uuid.uuid4().hex}.jpg"
    supabase.storage.from_(BUCKET_NAME).upload(
        path=file_path,
        file=buf.getvalue(),
        file_options={"content-type": "image/jpeg"},
    )
    return supabase.storage.from_(BUCKET_NAME).get_public_url(file_path)


@app.route("/restroom/<int:restroom_id>/review", methods=["GET", "POST"])
def submit_review(restroom_id: int):
    if request.method == "POST":
        # 1. שדות חובה מצוריאל (Task 41)
        recommendation = request.form.get("recommendation")
        stars = request.form.get("stars")

        # 2. צ'קבוקסים מלביא (Task 40)
        has_paper = "has_paper" in request.form
        has_soap = "has_soap" in request.form
        is_accessible = "is_accessible" in request.form

        # 3. טקסט ותמונה משלמה (Task 42)
        comment = request.form.get("comment", "").strip()
        image_file = request.files.get("review_image")

        # וולידציה בצד שרת
        if recommendation not in ["flush", "pass"] or not stars or not stars.isdigit() or not (1 <= int(stars) <= 5):
            flash("שגיאה: חובה לבחור המלצת Flush/Pass ודירוג של 1 עד 5 כוכבים.", "error")
            return render_template("review_form.html", restroom_id=restroom_id), 400

        if not supabase:
            flash("שגיאת הגדרה: חסרים משתני SUPABASE_URL או SUPABASE_SERVICE_ROLE_KEY בקובץ .env.", "error")
            return render_template("review_form.html", restroom_id=restroom_id), 500

        try:
            image_url = compress_and_upload_image(image_file, restroom_id)
            payload = {
                "restroom_id": restroom_id,
                "recommendation": recommendation,
                "stars": int(stars),
                "has_paper": has_paper,
                "has_soap": has_soap,
                "is_accessible": is_accessible,
                "comment": comment,
                "image_url": image_url,
            }
            supabase.table("reviews").insert(payload).execute()
            flash("תודה! הביקורת נשמרה בהצלחה.", "success")
            return redirect(url_for("submit_review", restroom_id=restroom_id))
        except Exception as exc:
            flash(f"שגיאה בשמירת הביקורת: {exc}", "error")
            return render_template("review_form.html", restroom_id=restroom_id), 500

    return render_template("review_form.html", restroom_id=restroom_id)


@app.route("/restroom/<int:restroom_id>/report", methods=["GET", "POST"])
def quick_report(restroom_id: int):
    if request.method == "POST":
        issue_type = request.form.get("issue_type", "").strip()
        short_note = request.form.get("short_note", "").strip()[:120]

        if not issue_type:
            flash("חובה לבחור סוג תקלה לפני השליחה.", "error")
            return render_template("quick_report.html", restroom_id=restroom_id), 400

        if not supabase:
            flash("שגיאת הגדרה: חסרים משתני חיבור ל-Supabase בקובץ .env.", "error")
            return render_template("quick_report.html", restroom_id=restroom_id), 500

        try:
            supabase.table("quick_reports").insert({
                "restroom_id": restroom_id,
                "issue_type": issue_type,
                "short_note": short_note,
            }).execute()
            flash("הדיווח המהיר נשלח בהצלחה!", "success")
            return redirect(url_for("quick_report", restroom_id=restroom_id))
        except Exception as exc:
            flash(f"שגיאה בשליחת הדיווח: {exc}", "error")
            return render_template("quick_report.html", restroom_id=restroom_id), 500

    return render_template("quick_report.html", restroom_id=restroom_id)


@app.route("/", methods=["GET"])
def home():
    active_filters = parse_filter_params(request.args)
    active_filter_count = sum(1 for enabled in active_filters.values() if enabled)
    restrooms = []
    load_error = None

    if not supabase:
        load_error = "שגיאת הגדרה: חסרים משתני חיבור ל-Supabase."
    else:
        try:
            restrooms = fetch_filtered_restrooms(supabase, active_filters)
        except Exception as exc:
            load_error = f"שגיאה בטעינת מתקני השירותים: {exc}"

    return render_template(
        "home.html",
        restrooms=restrooms,
        active_filters=active_filters,
        active_filter_count=active_filter_count,
        load_error=load_error,
    )


@app.route("/api/restrooms", methods=["GET"])
def get_filtered_restrooms():
    """Return restrooms matching all active S2 filters using strict AND logic."""
    active_filters = parse_filter_params(request.args)

    if not supabase:
        return jsonify({
            "error": "שגיאת הגדרה: חסרים משתני חיבור ל-Supabase.",
            "restrooms": [],
            "count": 0,
            "active_filters": active_filters,
        }), 500

    try:
        restrooms = fetch_filtered_restrooms(supabase, active_filters)
        return jsonify({
            "restrooms": restrooms,
            "count": len(restrooms),
            "active_filters": active_filters,
        })
    except Exception as exc:
        return jsonify({
            "error": f"שגיאה בטעינת תוצאות הסינון: {exc}",
            "restrooms": [],
            "count": 0,
            "active_filters": active_filters,
        }), 500


def _get_auth_client() -> Client | None:
    """Create an isolated Supabase client for auth calls so the shared DB client stays clean."""
    auth_key = os.environ.get("SUPABASE_ANON_KEY") or SUPABASE_KEY
    if not SUPABASE_URL or not auth_key:
        return None
    return create_client(SUPABASE_URL, auth_key)


def _get_safe_next_url(next_url: str) -> str:
    """Allow only safe relative internal redirects to prevent open redirects."""
    if next_url and next_url.startswith("/") and not next_url.startswith("//") and "\\" not in next_url:
        return next_url
    return "/"


def _auth_redirect(endpoint: str, next_url: str):
    """Redirect back to login/register while preserving a safe 'next' parameter."""
    safe_next = _get_safe_next_url(next_url)
    if next_url and safe_next != "/":
        return redirect(url_for(endpoint, next=safe_next))
    return redirect(url_for(endpoint))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        next_url = request.form.get("next", "").strip()

        if not email or not password:
            flash("נא למלא אימייל וסיסמה.", "error")
            return _auth_redirect("login", next_url)

        auth_client = _get_auth_client()
        if not auth_client:
            flash("שגיאת הגדרה: חסרים משתני חיבור ל-Supabase בקובץ .env.", "error")
            return _auth_redirect("login", next_url)

        try:
            res = auth_client.auth.sign_in_with_password({
                "email": email,
                "password": password,
            })
            if not res or not res.user:
                flash("אימייל או סיסמה שגויים.", "error")
                return _auth_redirect("login", next_url)

            session.clear()
            session["user_id"] = res.user.id
            session["user_email"] = res.user.email
            return redirect(_get_safe_next_url(next_url))
        except Exception as exc:
            err_msg = str(exc).lower()
            if "email not confirmed" in err_msg:
                flash("יש לאמת את כתובת האימייל לפני ההתחברות.", "error")
            else:
                flash(f"שגיאה בהתחברות: {exc}", "error")
            return _auth_redirect("login", next_url)
    return render_template("auth.html", mode="login")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        next_url = request.form.get("next", "").strip()

        if not email or not password:
            flash("נא למלא אימייל וסיסמה.", "error")
            return _auth_redirect("register", next_url)

        if len(password) < 6:
            flash("הסיסמה חייבת להכיל לפחות 6 תווים.", "error")
            return _auth_redirect("register", next_url)

        auth_client = _get_auth_client()
        if not auth_client:
            flash("שגיאת הגדרה: חסרים משתני חיבור ל-Supabase בקובץ .env.", "error")
            return _auth_redirect("register", next_url)

        try:
            res = auth_client.auth.sign_up({
                "email": email,
                "password": password,
            })
            if res and res.user and res.session:
                session.clear()
                session["user_id"] = res.user.id
                session["user_email"] = res.user.email
                return redirect(_get_safe_next_url(next_url))

            # Handle case where Supabase requires email confirmation before creating a session
            if res and res.user:
                flash("החשבון נוצר! יש לאמת את כתובת האימייל לפני ההתחברות.", "success")
                return _auth_redirect("login", next_url)

            flash("לא ניתן היה ליצור חשבון. נסה שוב.", "error")
            return _auth_redirect("register", next_url)
        except Exception as exc:
            err_msg = str(exc).lower()
            if "already registered" in err_msg or "already exists" in err_msg:
                flash("כתובת האימייל כבר רשומה במערכת.", "error")
            elif "invalid" in err_msg and "email" in err_msg:
                flash("כתובת האימייל אינה תקינה.", "error")
            elif "password" in err_msg:
                flash("הסיסמה אינה עומדת בדרישות המערכת (לפחות 6 תווים).", "error")
            elif "rate limit" in err_msg:
                flash("נשלחו יותר מדי ניסיונות הרשמה בזמן קצר. נסה שוב מאוחר יותר.", "error")
            else:
                flash(f"שגיאה בהרשמה: {exc}", "error")
            return _auth_redirect("register", next_url)

    return render_template("auth.html", mode="register")


@app.route("/logout", methods=["GET"])
def logout():
    session.clear()
    try:
        auth_client = _get_auth_client()
        if auth_client:
            auth_client.auth.sign_out()
    except Exception:
        pass
    return redirect("/")

@app.route("/restroom/<int:restroom_id>", methods=["GET"])
def restroom_details(restroom_id: int):
    empty_stats = {
        "total_reviews": 0,
        "flush_percent": None,
        "avg_stars": None,
        "has_paper": None,
        "has_soap": None,
        "is_accessible": None,
    }

    if not supabase:
        flash("שגיאת הגדרה: חסרים משתני חיבור ל-Supabase בקובץ .env.", "error")
        return render_template(
            "restroom_details.html",
            restroom_id=restroom_id,
            restroom={"id": restroom_id, "lat": None, "lng": None},
            reviews=[],
            stats=empty_stats,
        ), 500

    try:
        # Fetch the restroom record from public.restrooms
        restroom_res = (
            supabase.table("restrooms")
            .select("*")
            .eq("id", restroom_id)
            .limit(1)
            .execute()
        )
        if not restroom_res.data:
            return "Restroom not found", 404

        restroom = restroom_res.data[0]

        # Fetch reviews for this restroom, newest first
        reviews_res = (
            supabase.table("reviews")
            .select("*")
            .eq("restroom_id", restroom_id)
            .order("created_at", desc=True)
            .execute()
        )
        all_reviews = reviews_res.data or []
        recent_reviews = all_reviews[:10]

        # Compute summary stats from all reviews (fall back to restroom fields when empty)
        total_reviews = len(all_reviews)
        flush_count = sum(
            1 for r in all_reviews if (r.get("recommendation") or "").lower() == "flush"
        )
        flush_percent = round((flush_count / total_reviews) * 100) if total_reviews else None

        star_values = [
            r["stars"] for r in all_reviews if isinstance(r.get("stars"), (int, float))
        ]
        avg_stars = round(sum(star_values) / len(star_values), 1) if star_values else None

        latest_review = all_reviews[0] if all_reviews else None

        stats = {
            "total_reviews": total_reviews,
            "flush_percent": flush_percent,
            "avg_stars": avg_stars,
            "has_paper": latest_review.get("has_paper") if latest_review else None,
            "has_soap": latest_review.get("has_soap") if latest_review else None,
            "is_accessible": (
                latest_review.get("is_accessible")
                if latest_review is not None and latest_review.get("is_accessible") is not None
                else restroom.get("is_accessible")
            ),
        }

        return render_template(
            "restroom_details.html",
            restroom_id=restroom_id,
            restroom=restroom,
            reviews=recent_reviews,
            stats=stats,
        )

    except Exception as exc:
        flash(f"שגיאה בטעינת פרטי השירותים: {exc}", "error")
        return render_template(
            "restroom_details.html",
            restroom_id=restroom_id,
            restroom={"id": restroom_id, "lat": None, "lng": None},
            reviews=[],
            stats=empty_stats,
        ), 500
    
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
