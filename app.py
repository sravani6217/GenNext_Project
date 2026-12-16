from dotenv import load_dotenv
import os

load_dotenv()

app = Flask(__name__)

app.config["SECRET_KEY"] = os.getenv("SECRET_KEY")
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
    "SQLALCHEMY_DATABASE_URI",
    "sqlite:///gennext.db"
)

import os
import re
import json
import uuid
from datetime import datetime
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from dotenv import load_dotenv
from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, abort
)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from PyPDF2 import PdfReader
from docx import Document


# --------------------------------------------------
# 1. CONFIGURATION
# --------------------------------------------------

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

app = Flask(__name__)

app.config["SECRET_KEY"] = os.getenv("SECRET_KEY")

if not app.config["SECRET_KEY"]:
    raise RuntimeError("SECRET_KEY must be configured in .env")

app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
    "DATABASE_URL",
    f"sqlite:///{BASE_DIR / 'gennext.db'}"
)

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

app.config["UPLOAD_FOLDER"] = str(BASE_DIR / "uploads")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = (
    os.getenv("FLASK_ENV") == "production"
)

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

db = SQLAlchemy(app)
csrf = CSRFProtect(app)

ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}


# --------------------------------------------------
# 2. DATABASE MODELS
# --------------------------------------------------

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(100), nullable=False)

    email = db.Column(
        db.String(150),
        unique=True,
        nullable=False,
        index=True
    )

    password = db.Column(db.String(255), nullable=False)

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )


class Candidate(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=False,
        index=True
    )

    name = db.Column(db.String(150), nullable=False)

    email = db.Column(db.String(150))

    filename = db.Column(db.String(255))

    resume_text = db.Column(db.Text)

    skills = db.Column(db.Text)

    score = db.Column(db.Float, default=0)

    matched_skills = db.Column(db.Text)

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )


class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(150), nullable=False)

    description = db.Column(db.Text)

    price = db.Column(db.Float, nullable=False)

    image = db.Column(db.String(255))


class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=False
    )

    total = db.Column(db.Float, nullable=False)

    status = db.Column(
        db.String(50),
        default="Placed"
    )

    items = db.Column(db.Text)

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )


# --------------------------------------------------
# 3. AUTHENTICATION HELPER
# --------------------------------------------------

def login_required():
    if "user_id" not in session:
        flash("Please login first.", "warning")
        return False

    return True


# --------------------------------------------------
# 4. RESUME PROCESSING
# --------------------------------------------------

def allowed_file(filename):

    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower()
        in ALLOWED_EXTENSIONS
    )


def extract_resume_text(filepath):

    extension = Path(filepath).suffix.lower()

    if extension == ".pdf":

        reader = PdfReader(filepath)

        if reader.is_encrypted:
            raise ValueError("Password-protected PDFs are not supported.")

        return "\n".join(
            page.extract_text() or ""
            for page in reader.pages
        )

    elif extension == ".docx":

        document = Document(filepath)

        return "\n".join(
            paragraph.text
            for paragraph in document.paragraphs
        )

    elif extension == ".txt":

        with open(
            filepath,
            "r",
            encoding="utf-8",
            errors="ignore"
        ) as file:

            return file.read()

    return ""


# --------------------------------------------------
# 5. CANDIDATE SCORING
# --------------------------------------------------

def calculate_candidate_score(resume_text, required_skills):

    resume_text = resume_text.lower()

    skills = list(dict.fromkeys(
        skill.strip().lower()
        for skill in required_skills.split(",")
        if skill.strip()
    ))

    matched = []

    for skill in skills:

        # Escape special regex characters.
        escaped_skill = re.escape(skill)

        # Match complete phrases or terms.
        pattern = (
            r"(?<!\w)"
            + escaped_skill
            + r"(?!\w)"
        )

        if re.search(pattern, resume_text):
            matched.append(skill)

    score = (
        (len(matched) / len(skills)) * 100
        if skills else 0
    )

    return round(score, 2), matched


# --------------------------------------------------
# 6. AWS SNS NOTIFICATION
# --------------------------------------------------

def send_aws_notification(message):

    topic_arn = os.getenv("SNS_TOPIC_ARN")

    region = os.getenv("AWS_REGION", "ap-south-1")

    if not topic_arn:
        return False

    try:

        sns = boto3.client(
            "sns",
            region_name=region
        )

        sns.publish(
            TopicArn=topic_arn,
            Message=message,
            Subject="GenNext Notification"
        )

        return True

    except (BotoCoreError, ClientError) as error:

        app.logger.error(
            "SNS notification failed: %s",
            error
        )

        return False


# --------------------------------------------------
# 7. DYNAMODB CONNECTION
# --------------------------------------------------

def get_dynamodb():

    table_name = os.getenv("DYNAMODB_TABLE")

    if not table_name:
        return None

    try:

        dynamodb = boto3.resource(
            "dynamodb",
            region_name=os.getenv(
                "AWS_REGION",
                "ap-south-1"
            )
        )

        return dynamodb.Table(table_name)

    except (BotoCoreError, ClientError) as error:

        app.logger.error(
            "DynamoDB connection failed: %s",
            error
        )

        return None


# --------------------------------------------------
# 8. HOME PAGE
# --------------------------------------------------

@app.route("/")
def index():

    return render_template("index.html")


# --------------------------------------------------
# 9. REGISTRATION
# --------------------------------------------------

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        name = request.form.get(
            "name", ""
        ).strip()

        email = request.form.get(
            "email", ""
        ).strip().lower()

        password = request.form.get("password", "")

        if not name or len(name) > 100:
            flash("Please enter a valid name.", "danger")
            return redirect(url_for("register"))

        if not re.fullmatch(
            r"[^@\s]+@[^@\s]+\.[^@\s]+",
            email
        ):
            flash("Please enter a valid email.", "danger")
            return redirect(url_for("register"))

        if len(password) < 8:
            flash(
                "Password must contain at least 8 characters.",
                "danger"
            )
            return redirect(url_for("register"))

        existing_user = User.query.filter_by(
            email=email
        ).first()

        if existing_user:
            flash("Email already registered.", "danger")
            return redirect(url_for("register"))

        user = User(
            name=name,
            email=email,
            password=generate_password_hash(password)
        )

        try:

            db.session.add(user)
            db.session.commit()

        except Exception:

            db.session.rollback()

            flash("Registration failed. Please try again.", "danger")

            return redirect(url_for("register"))

        flash(
            "Registration successful! Please login.",
            "success"
        )

        return redirect(url_for("login"))

    return render_template("register.html")


# --------------------------------------------------
# 10. LOGIN
# --------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        email = request.form.get(
            "email", ""
        ).strip().lower()

        password = request.form.get("password", "")

        user = User.query.filter_by(
            email=email
        ).first()

        if user and check_password_hash(
            user.password,
            password
        ):

            session.clear()

            session["user_id"] = user.id
            session["user_name"] = user.name

            flash("Welcome to GenNext!", "success")

            return redirect(url_for("dashboard"))

        flash(
            "Incorrect email or password.",
            "danger"
        )

    return render_template("login.html")


# --------------------------------------------------
# 11. LOGOUT
# --------------------------------------------------

@app.route("/logout", methods=["POST"])
def logout():

    session.clear()

    flash("You have logged out.", "info")

    return redirect(url_for("index"))


# --------------------------------------------------
# 12. DASHBOARD
# --------------------------------------------------

@app.route("/dashboard")
def dashboard():

    if not login_required():
        return redirect(url_for("login"))

    user_id = session["user_id"]

    total_candidates = Candidate.query.filter_by(
        user_id=user_id
    ).count()

    shortlisted = Candidate.query.filter(
        Candidate.user_id == user_id,
        Candidate.score >= 70
    ).count()

    total_products = Product.query.count()

    recent_candidates = Candidate.query.filter_by(
        user_id=user_id
    ).order_by(
        Candidate.created_at.desc()
    ).limit(5).all()

    return render_template(
        "dashboard.html",
        total_candidates=total_candidates,
        shortlisted=shortlisted,
        total_products=total_products,
        recent_candidates=recent_candidates
    )


# --------------------------------------------------
# 13. RESUME UPLOAD
# --------------------------------------------------

@app.route("/upload-resume", methods=["GET", "POST"])
def upload_resume():

    if not login_required():
        return redirect(url_for("login"))

    if request.method == "POST":

        file = request.files.get("resume")

        candidate_name = request.form.get(
            "name", ""
        ).strip()

        candidate_email = request.form.get(
            "email", ""
        ).strip().lower()

        required_skills = request.form.get(
            "skills", ""
        ).strip()

        if not candidate_name or not required_skills:
            flash(
                "Candidate name and job skills are required.",
                "danger"
            )
            return redirect(url_for("upload_resume"))

        if not file or not file.filename:
            flash("Please select a resume.", "danger")
            return redirect(url_for("upload_resume"))

        if not allowed_file(file.filename):
            flash(
                "Only PDF, DOCX and TXT files are allowed.",
                "danger"
            )
            return redirect(url_for("upload_resume"))

        if len(candidate_name) > 150:
            flash("Candidate name is too long.", "danger")
            return redirect(url_for("upload_resume"))

        if len(required_skills) > 2000:
            flash("Skills input is too long.", "danger")
            return redirect(url_for("upload_resume"))

        original_name = secure_filename(file.filename)

        unique_name = (
            f"{uuid.uuid4().hex}_{original_name}"
        )

        filepath = os.path.join(
            app.config["UPLOAD_FOLDER"],
            unique_name
        )

        try:

            file.save(filepath)

            resume_text = extract_resume_text(filepath)

            if not resume_text.strip():
                raise ValueError(
                    "No readable text found in resume."
                )

            score, matched = calculate_candidate_score(
                resume_text,
                required_skills
            )

            candidate = Candidate(
                user_id=session["user_id"],
                name=candidate_name,
                email=candidate_email,
                filename=unique_name,
                resume_text=resume_text,
                skills=required_skills,
                score=score,
                matched_skills=json.dumps(matched)
            )

            db.session.add(candidate)
            db.session.commit()

            send_aws_notification(
                f"New candidate uploaded: {candidate_name}. "
                f"Matching score: {score}%"
            )

            flash(
                f"Resume processed successfully! "
                f"Matching score: {score}%",
                "success"
            )

        except Exception as error:

            db.session.rollback()

            if os.path.exists(filepath):
                os.remove(filepath)

            app.logger.error(
                "Resume processing failed: %s",
                error
            )

            flash(
                "Could not process the resume. "
                "Check its contents and format.",
                "danger"
            )

        return redirect(url_for("candidates"))

    return render_template("upload_resume.html")


# --------------------------------------------------
# 14. CANDIDATE FILTERING
# --------------------------------------------------

@app.route("/candidates")
def candidates():

    if not login_required():
        return redirect(url_for("login"))

    user_id = session["user_id"]

    minimum_score = request.args.get(
        "score", 0, type=float
    )

    minimum_score = max(
        0,
        min(100, minimum_score)
    )

    search = request.args.get(
        "search", ""
    ).strip()

    query = Candidate.query.filter(
        Candidate.user_id == user_id,
        Candidate.score >= minimum_score
    )

    if search:

        query = query.filter(
            Candidate.name.ilike(f"%{search}%")
        )

    all_candidates = query.order_by(
        Candidate.score.desc()
    ).all()

    return render_template(
        "candidates.html",
        candidates=all_candidates,
        minimum_score=minimum_score,
        search=search
    )


# --------------------------------------------------
# 15. PRODUCT LISTING
# --------------------------------------------------

@app.route("/products")
def products():

    all_products = Product.query.all()

    return render_template(
        "products.html",
        products=all_products
    )


# --------------------------------------------------
# 16. ADD TO CART
# --------------------------------------------------

@app.route(
    "/add-to-cart/<int:product_id>",
    methods=["POST"]
)
def add_to_cart(product_id):

    product = db.session.get(
        Product,
        product_id
    )

    if not product:
        flash("Product not found.", "danger")
        return redirect(url_for("products"))

    cart = session.get("cart", {})

    product_key = str(product_id)

    quantity = cart.get(product_key, 0)

    if not isinstance(quantity, int) or quantity < 0:
        quantity = 0

    if quantity >= 20:
        flash("Maximum quantity reached.", "warning")
        return redirect(url_for("cart"))

    cart[product_key] = quantity + 1

    session["cart"] = cart

    flash("Product added to cart.", "success")

    return redirect(url_for("cart"))


# --------------------------------------------------
# 17. CART
# --------------------------------------------------

@app.route("/cart")
def cart():

    cart_items = []

    total = 0

    cart_data = session.get("cart", {})

    for product_id, quantity in cart_data.items():

        try:
            product_id = int(product_id)
            quantity = int(quantity)
        except (ValueError, TypeError):
            continue

        if quantity < 1 or quantity > 20:
            continue

        product = db.session.get(
            Product,
            product_id
        )

        if product:

            subtotal = product.price * quantity

            total += subtotal

            cart_items.append({
                "product": product,
                "quantity": quantity,
                "subtotal": subtotal
            })

    return render_template(
        "cart.html",
        cart_items=cart_items,
        total=round(total, 2)
    )


# --------------------------------------------------
# 18. REMOVE FROM CART
# --------------------------------------------------

@app.route(
    "/remove-from-cart/<int:product_id>",
    methods=["POST"]
)
def remove_from_cart(product_id):

    cart = session.get("cart", {})

    cart.pop(str(product_id), None)

    session["cart"] = cart

    flash("Product removed.", "info")

    return redirect(url_for("cart"))


# --------------------------------------------------
# 19. CHECKOUT
# --------------------------------------------------

@app.route("/checkout", methods=["GET", "POST"])
def checkout():

    if not login_required():
        return redirect(url_for("login"))

    cart = session.get("cart", {})

    if not cart:
        flash("Your cart is empty.", "warning")
        return redirect(url_for("products"))

    total = 0

    items = []

    for product_id, quantity in cart.items():

        try:
            product_id = int(product_id)
            quantity = int(quantity)
        except (ValueError, TypeError):
            continue

        if quantity < 1 or quantity > 20:
            continue

        product = db.session.get(
            Product,
            product_id
        )

        if product:

            subtotal = round(
                product.price * quantity,
                2
            )

            total += subtotal

            items.append({
                "product_id": product.id,
                "name": product.name,
                "quantity": quantity,
                "price": product.price
            })

    if not items:
        session["cart"] = {}

        flash("Your cart is empty.", "warning")

        return redirect(url_for("products"))

    total = round(total, 2)

    if request.method == "POST":

        try:

            order = Order(
                user_id=session["user_id"],
                total=total,
                items=json.dumps(items)
            )

            db.session.add(order)

            db.session.commit()

            session["cart"] = {}

            send_aws_notification(
                f"New GenNext order placed. "
                f"Order ID: {order.id}"
            )

            return redirect(
                url_for(
                    "order_success",
                    order_id=order.id
                )
            )

        except Exception as error:

            db.session.rollback()

            app.logger.error(
                "Checkout failed: %s",
                error
            )

            flash(
                "Order could not be placed. Please try again.",
                "danger"
            )

    return render_template(
        "checkout.html",
        items=items,
        total=total
    )


# --------------------------------------------------
# 20. ORDER SUCCESS
# --------------------------------------------------

@app.route("/order-success/<int:order_id>")
def order_success(order_id):

    if not login_required():
        return redirect(url_for("login"))

    order = db.session.get(
        Order,
        order_id
    )

    if not order or order.user_id != session["user_id"]:

        flash("Order not found.", "danger")

        return redirect(url_for("orders"))

    return render_template(
        "order_success.html",
        order=order
    )


# --------------------------------------------------
# 21. ORDER HISTORY
# --------------------------------------------------

@app.route("/orders")
def orders():

    if not login_required():
        return redirect(url_for("login"))

    user_orders = Order.query.filter_by(
        user_id=session["user_id"]
    ).order_by(
        Order.created_at.desc()
    ).all()

    return render_template(
        "orders.html",
        orders=user_orders
    )


# --------------------------------------------------
# 22. DATABASE INITIALIZATION
# --------------------------------------------------

with app.app_context():

    db.create_all()

    if Product.query.count() == 0:

        sample_products = [

            Product(
                name="Resume Analysis",
                description="AI-powered resume evaluation.",
                price=199,
                image="resume.jpg"
            ),

            Product(
                name="Career Assessment",
                description="Professional career assessment service.",
                price=299,
                image="career.jpg"
            ),

            Product(
                name="Recruitment Package",
                description="Candidate screening package.",
                price=499,
                image="recruitment.jpg"
            )

        ]

        db.session.add_all(sample_products)

        db.session.commit()


# --------------------------------------------------
# 23. ERROR HANDLING
# --------------------------------------------------

@app.errorhandler(413)
def file_too_large(error):

    flash(
        "File is too large. Maximum size is 5 MB.",
        "danger"
    )

    return redirect(url_for("upload_resume"))


@app.errorhandler(404)
def page_not_found(error):

    return "404 - Page not found", 404


# --------------------------------------------------
# 24. RUN APPLICATION
# --------------------------------------------------

if __name__ == "__main__":

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=os.getenv("FLASK_DEBUG", "false").lower() == "true"
    )
